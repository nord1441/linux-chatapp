import json
import os
import unittest

from characterchat.memory.backup import transcript as t
from characterchat.memory.backup.transcript import Line, Limits, Ok, Rejected

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "backup_transcript_cases.json")
with open(FIXTURE, encoding="utf-8") as f:
    CASES = json.load(f)


LOSSY = {"unpaired_surrogates", "unpaired_surrogates/decode"}


def to_line(d, name=""):
    # the fixture generator wrote unpaired surrogates as "?"; the true text is what the encoded string escapes
    text = "a\ud800b\udc00c\ud83d" if name in LOSSY else d["text"]
    return Line(d["seq"], d["role"], text, d["emotion"], d["createdAt"], d["llmLabel"], d["prevHash"])


def to_limits(d):
    return Limits(d["maxMessages"], d["maxMessageChars"], d["maxTotalChars"]) if d else Limits()


def L(seq, text="x", role="user", prev_hash=None, emotion=None, llm=None, at=1):
    return Line(seq, role, text, emotion, at, llm, prev_hash)


def page(*lines):
    return t.header("sid") + "\n\n" + t.encode(list(lines))


class SharedCases(unittest.TestCase):
    def test_every_case(self):
        self.assertEqual(137, len(CASES))
        for c in CASES:
            with self.subTest(c["name"]):
                lines = [to_line(x, c["name"]) for x in c["lines"]]
                if c["kind"] == "encode":
                    if c.get("encode_error"):
                        with self.assertRaises(ValueError):
                            t.encode(lines)
                    else:
                        self.assertEqual(c["encoded"], t.encode(lines))
                    self.assertEqual(len(lines), len(c["hashes"]))
                    for ln, h in zip(lines, c["hashes"]):
                        self.assertEqual(h, t.chain_hash(ln))
                else:
                    r = t.decode(c["page"], to_limits(c.get("limits")))
                    exp = c["decode"]
                    if exp.get("ok"):
                        self.assertIsInstance(r, Ok)
                        self.assertEqual(exp["syncId"], r.sync_id)
                        self.assertEqual([to_line(x, c["name"]) for x in exp["lines"]], r.lines)
                    else:
                        self.assertIsInstance(r, Rejected)
                        self.assertEqual(exp["reject"], r.reason.name)


class RoundTrip(unittest.TestCase):
    def test_awkward_texts(self):
        texts = ["a`b", "</content>", 'q"uote', "back\\slash", "😀 emoji", "x" * 2500, "\n\n\n", "a\r\nb", " ",
                 "  ", "<>&", "😀" * 1200, "```", "\ud800 lone", "tab\t"]
        lines = [L(i, tx, "user" if i % 2 == 0 else "assistant") for i, tx in enumerate(texts)]
        r = t.decode(t.header("s") + "\n\n" + t.encode(lines))
        self.assertIsInstance(r, Ok)
        self.assertEqual([x.text for x in lines], [x.text for x in r.lines])

    def test_every_line_within_limit(self):
        enc = t.encode([L(0, "`\"\\" * 3000 + "😀" * 700, emotion="e" * 64, llm="l" * 256)])
        for ln in enc.split("\n")[1:-1]:
            self.assertLessEqual(t._ulen(ln), t.MAX_LINE_CHARS)


class Duplicates(unittest.TestCase):
    def test_first_wins(self):
        r = t.decode(page(L(0, "first"), L(0, "second"), L(1, "z")))
        self.assertEqual(["first", "z"], [x.text for x in r.lines])


class Chain(unittest.TestCase):
    def test_chain_and_foreign_tail(self):
        a = L(0, "a", prev_hash="")
        b = L(1, "b", "assistant", prev_hash=t.chain_hash(a))
        c = L(2, "c", prev_hash="deadbeef0000")
        r = t.decode(page(a, b, c, L(3, "d", prev_hash=t.chain_hash(c))))
        self.assertEqual([0, 1], [x.seq for x in r.lines])

    def test_legacy_lines_unchecked(self):
        r = t.decode(page(L(0, "a"), L(1, "b", prev_hash="ffff"), L(2, "c")))
        self.assertEqual([0, 2], [x.seq for x in r.lines])
        r = t.decode(page(L(0, "a"), L(1, "b"), L(2, "c")))
        self.assertEqual([0, 1, 2], [x.seq for x in r.lines])

    def test_default_prev_hash_is_legacy_none(self):
        ln = Line(0, "user", "a", None, 1, None)
        self.assertIsNone(ln.prev_hash)
        enc = t.encode([ln, Line(1, "user", "b", None, 2, None)])
        self.assertNotIn('"h"', enc)
        r = t.decode(t.header("s") + "\n\n" + enc)
        self.assertEqual([None, None], [x.prev_hash for x in r.lines])
        self.assertEqual([0, 1], [x.seq for x in r.lines])


class Rejections(unittest.TestCase):
    def reason(self, p, limits=Limits()):
        r = t.decode(p, limits)
        self.assertIsInstance(r, Rejected)
        return r.reason.name

    def test_encode_errors(self):
        for bad in (L(0, role="system"), L(-1), L(0, "x" * 200_001), L(0, emotion="e" * 65), L(0, llm="l" * 257)):
            with self.assertRaises(ValueError):
                t.encode([bad])

    def test_encode_numeric_ranges(self):
        for bad in (L(2**31), L(True), L(0, at=2**63), L(0, at=-2**63 - 1), L(0, at=True), L(1.5)):
            with self.assertRaises(ValueError):
                t.encode([bad])
        t.encode([L(2**31 - 1, at=-2**63), L(0, at=2**63 - 1)])

    def test_decode_reasons(self):
        self.assertEqual("CORRUPT", self.reason("nothing"))
        self.assertEqual("UNKNOWN_VERSION", self.reason('```txt\n{"v":2,"sync":"s"}\n```'))
        self.assertEqual("CORRUPT", self.reason('```txt\n{broken\n```'))
        body = page(L(0, "x"), L(1, "y"), L(2, "z"))
        self.assertEqual("TOO_LARGE", self.reason(body, Limits(max_messages=2)))
        self.assertEqual("TOO_LARGE", self.reason(body, Limits(max_total_chars=2)))
        self.assertEqual("TOO_LARGE", self.reason(page(L(0, "x" * 11)), Limits(max_message_chars=10)))
        self.assertEqual("CORRUPT", self.reason(t.header("s") + "\n" + t.encode([L(0, "x")]).replace('"user"', '"bot"')))
        self.assertEqual("CORRUPT", self.reason(t.header("s") + "\n" + t.encode([L(999_999_999)])))

    def test_never_raises_on_deep_nesting(self):
        r = t.decode(t.header("s") + "\n```txt\n" + "[" * 100000 + "\n```")
        self.assertIsInstance(r, Rejected)


class Fit(unittest.TestCase):
    def test_fit_text_short_unchanged(self):
        self.assertEqual("x" * 200_000, t.fit_text("x" * 200_000))

    def test_fit_text_cuts_and_marks_idempotent(self):
        out = t.fit_text("y" * 200_001)
        self.assertEqual(200_000, t._ulen(out))
        self.assertTrue(out.endswith(t.TRUNCATION_MARKER))
        self.assertEqual(out, t.fit_text(out))
        t.encode([L(0, out)])

    def test_fit_text_does_not_split_surrogates(self):
        cut = 200_000 - len(t.TRUNCATION_MARKER)
        text = "a" * (cut - 1) + "😀" + "b" * 100
        out = t.fit_text(text)
        self.assertEqual("a" * (cut - 1) + t.TRUNCATION_MARKER, out)
        self.assertEqual(200_000 - 1, t._ulen(out))

    def test_fit_labels(self):
        self.assertEqual((None, None), t.fit_labels(None, None))
        e, l = t.fit_labels("e" * 100, "l" * 300)
        self.assertEqual(("e" * 64, "l" * 256), (e, l))
        e, l = t.fit_labels("😀" * 40, None)
        self.assertEqual("😀" * 32, e)
        e, l = t.fit_labels("e" * 64, "`" * 256)  # escaped width is what bounds llm
        self.assertEqual((e, l), t.fit_labels(e, l))
        t.encode([L(2**31 - 1, emotion=e, llm=l, at=-2**63, prev_hash="0" * 12)])
        self.assertLess(len(l), 256)
        e, l = t.fit_labels("a" * 64, "😀" * 128)
        self.assertEqual(e, "a" * 64)
        t.encode([L(0, emotion=e, llm=l)])


if __name__ == "__main__":
    unittest.main()
