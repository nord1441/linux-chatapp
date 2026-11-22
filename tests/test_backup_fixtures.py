import json
import unittest
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"
NOTION = FIXTURES / "notion-backup"


class NotionFixtures(unittest.TestCase):
    def test_sample_files_exist_and_parse(self):
        files = sorted(p for p in NOTION.iterdir() if p.is_file())
        self.assertGreaterEqual(len(files), 13)
        for p in files:
            if p.suffix == ".txt":
                continue
            with self.subTest(file=p.name):
                json.loads(p.read_text(encoding="utf-8"))


class TranscriptCases(unittest.TestCase):
    def test_cases_present_and_well_formed(self):
        cases = json.loads((FIXTURES / "backup_transcript_cases.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(cases), 1)
        names = [c["name"] for c in cases]
        self.assertEqual(len(names), len(set(names)))
        for c in cases:
            with self.subTest(case=c["name"]):
                self.assertIn(c["kind"], ("encode", "decode"))
                for line in c["lines"]:
                    self.assertEqual(
                        set(line),
                        {"seq", "role", "text", "emotion", "createdAt", "llmLabel", "prevHash"},
                    )
                if c["kind"] == "decode":
                    d = c["decode"]
                    self.assertTrue(d.get("ok") or d.get("reject") in ("CORRUPT", "TOO_LARGE", "UNKNOWN_VERSION"))


if __name__ == "__main__":
    unittest.main()
