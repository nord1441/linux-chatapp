import unittest
from datetime import datetime

from characterchat.memory.backup import restorer, transcript
from characterchat.memory.backup.writer import SAME_AS_MEMORY, BackupError, BackupSessionSummary
from characterchat.memory.tool_call import PERMANENT, TRANSIENT, NotionWriteError
from characterchat.ui import backup_logic as bl

A = "a" * 32
B = "b" * 32
URL_B = "https://www.notion.so/ws/Title-" + B


def candidate(match=(), done=False):
    s = BackupSessionSummary("p" * 32, "sid", "題", "ミク", 12, 1_700_000_000_000, 1)
    return restorer.RestoreCandidate(s, done, list(match))


class ValidateTest(unittest.TestCase):
    def test_rejects_empty_and_garbage_and_foreign_urls(self):
        for raw in ("", "   ", "hello", "https://example.com/" + B, None):
            ok, msg = bl.validate_backup_database(raw, [A])
            self.assertFalse(ok, raw)
            self.assertEqual(msg, bl.DB_INPUT_ERROR)

    def test_rejects_the_memory_database(self):
        for raw in (A, URL_B if False else "https://www.notion.so/x-" + A, A[:8] + "-" + A[8:12] + "-" + A[12:16] + "-" + A[16:20] + "-" + A[20:]):
            ok, msg = bl.validate_backup_database(raw, [A])
            self.assertEqual((ok, msg), (False, bl.DB_SAME_AS_MEMORY))

    def test_accepts_other_database(self):
        self.assertEqual(bl.validate_backup_database(URL_B, [A, None]), (True, ""))
        self.assertEqual(bl.validate_backup_database(B, []), (True, ""))

    def test_memory_side_refuses_backup_database(self):
        self.assertEqual(bl.validate_memory_database(B, URL_B and B), (False, bl.DB_SAME_AS_BACKUP))
        self.assertEqual(bl.validate_memory_database(A, B), (True, ""))
        self.assertEqual(bl.validate_memory_database(A, None), (True, ""))
        self.assertFalse(bl.validate_memory_database("zzz", B)[0])


class EnsureStatusTest(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(bl.status_of_error(BackupError(PERMANENT, SAME_AS_MEMORY)), "SAME_AS_MEMORY")
        self.assertEqual(bl.status_of_error(BackupError(PERMANENT, "x")), "PERMANENT")
        self.assertEqual(bl.status_of_error(NotionWriteError(TRANSIENT, "x")), "TRANSIENT")
        self.assertEqual(bl.status_of_error(RuntimeError("secret")), "TRANSIENT")

    def test_texts_are_fixed(self):
        self.assertEqual(bl.db_status_text("READY"), "データベースを確認しました")
        self.assertEqual(bl.db_status_text("SAME_AS_MEMORY"), bl.DB_SAME_AS_MEMORY)
        self.assertEqual(bl.db_status_text("NONE"), "")


class EnableTest(unittest.TestCase):
    def test_confirm_only_for_ready_saved_database(self):
        self.assertTrue(bl.can_show_enable_confirm(A, "READY", A))
        self.assertFalse(bl.can_show_enable_confirm(None, "READY", A))
        self.assertFalse(bl.can_show_enable_confirm(A, "CHECKING", A))
        self.assertFalse(bl.can_show_enable_confirm(A, "READY", B))
        self.assertFalse(bl.can_show_enable_confirm(A, "TRANSIENT", A))

    def test_fixed_texts(self):
        self.assertEqual(bl.import_prompt_text(), "過去の会話もバックアップする")
        self.assertIn("全文", bl.enable_body_text())
        self.assertIn("平文", bl.enable_body_text())

    def test_not_before(self):
        self.assertEqual(bl.not_before_for(True, 5000), 0)
        self.assertEqual(bl.not_before_for(False, 5000), 5000)


class StatusTextTest(unittest.TestCase):
    def test_counts(self):
        self.assertEqual(bl.pending_text(3), "送信待ち: 3 件")
        self.assertEqual(bl.failed_text(0), "失敗: 0 件")
        self.assertEqual(bl.retry_done_text(2), "2 件を再試行に回しました")

    def test_last_checked(self):
        self.assertEqual(bl.last_checked_text(None), "まだ確認していません")
        ms = int(datetime(2026, 1, 2, 3, 4).timestamp() * 1000)
        self.assertEqual(bl.last_checked_text(ms), "最後に確認: 2026/01/02 03:04")

    def test_importable_and_failure(self):
        self.assertEqual(bl.importable_text(4), "取り込める会話: 4 件（「バックアップから復元」から取り込めます）")
        self.assertEqual(bl.PULL_FAILED, "他の端末の確認に失敗しました。次の確認でやり直します")
        self.assertNotIn("Notion", bl.PULL_FAILED)


class RestoreTest(unittest.TestCase):
    def test_results(self):
        R = transcript.Reject
        self.assertEqual(bl.restore_message(restorer.Imported(1)), "取り込みました")
        self.assertEqual(bl.restore_message(restorer.AlreadyImported()), "すでに取り込み済みです")
        self.assertIn("形式", bl.restore_message(restorer.Rejected(R.UNKNOWN_VERSION)))
        self.assertIn("壊れて", bl.restore_message(restorer.Rejected(R.CORRUPT)))
        self.assertIn("大きすぎ", bl.restore_message(restorer.Rejected(R.TOO_LARGE)))
        self.assertIn("取り込めませんでした", bl.restore_message(restorer.Failed()))
        self.assertIsNone(bl.restore_message(restorer.CharacterRequired()))

    def test_marks_imported(self):
        self.assertTrue(bl.marks_imported(restorer.Imported(1)))
        self.assertTrue(bl.marks_imported(restorer.AlreadyImported()))
        self.assertFalse(bl.marks_imported(restorer.Failed()))

    def test_character_choice(self):
        self.assertEqual(bl.choose_character(candidate([7])), 7)
        self.assertIsNone(bl.choose_character(candidate([7, 8])))
        self.assertIsNone(bl.choose_character(candidate([])))

    def test_meta_and_list_errors(self):
        c = candidate()
        self.assertEqual(bl.entry_meta(c.summary), "最終更新 " + datetime.fromtimestamp(1_700_000_000).strftime("%Y/%m/%d %H:%M") + " ・ 12 件")
        self.assertIn("接続", bl.list_error_text(TRANSIENT))
        self.assertIn("設定", bl.list_error_text(PERMANENT))

    def test_merge_pages_dedups_and_sorts(self):
        def c(pid, upd):
            return restorer.RestoreCandidate(BackupSessionSummary(pid, pid, "t", "n", 1, upd, 0), False, [])
        merged = bl.merge_candidates([c("a", 1), c("b", 5)], [c("b", 9), c("c", 3)])
        self.assertEqual([x.summary.page_id for x in merged], ["b", "c", "a"])
        self.assertEqual(merged[0].summary.updated_at_ms, 5)


if __name__ == "__main__":
    unittest.main()
