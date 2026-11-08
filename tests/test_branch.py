import os
import unittest

from characterchat.chat.attachments import NewAttachment
from tests.test_attachments import AttachmentTestBase


class BranchRepositoryTest(AttachmentTestBase):
    def conversation(self):
        self.say("user", "u1", 10, [self.photo("p1.jpg")])
        self.repo.append(self.sid, "assistant", "a1", "joy", 11, llm_label="OPENAI:m")
        self.say("user", "u2", 12)
        self.say("assistant", "a2", 13)
        self.say("user", "u3", 14)
        return self.repo.messages(self.sid)

    def test_branch_copies_messages_before_target(self):
        msgs = self.conversation()
        new = self.repo.branch(self.sid, msgs[2].id, 100)
        copied = self.repo.messages(new.id)
        self.assertEqual([(m.role, m.text, m.emotion, m.llm_label, m.created_at) for m in copied],
                         [("user", "u1", None, None, 10), ("assistant", "a1", "joy", "OPENAI:m", 11)])
        self.assertEqual(len(self.repo.messages(self.sid)), 5)
        self.assertEqual(new.branched_from_session_id, self.sid)
        self.assertEqual(self.repo.get(new.id).branched_from_session_id, self.sid)
        self.assertEqual((new.character_id, new.started_at), (1, 100))

    def test_branch_copies_photo_files_independently(self):
        msgs = self.conversation()
        new = self.repo.branch(self.sid, msgs[2].id, 100)
        old_path = msgs[0].attachments[0].path
        new_path = self.repo.messages(new.id)[0].attachments[0].path
        self.assertNotEqual(old_path, new_path)
        self.repo.delete_local(self.sid)
        self.assertEqual(self.files.list(), [new_path])
        other = self.repo.branch(new.id, self.repo.messages(new.id)[0].id, 200)  # branch of a branch
        self.assertEqual(self.repo.messages(other.id), [])
        self.repo.delete_local(new.id)
        self.assertEqual(self.files.list(), [])

    def test_deleting_branch_keeps_original_photos(self):
        msgs = self.conversation()
        new = self.repo.branch(self.sid, msgs[2].id, 100)
        self.repo.delete_local(new.id)
        self.assertEqual(self.files.list(), [msgs[0].attachments[0].path])

    def test_branch_with_lost_photo_keeps_placeholder(self):
        msgs = self.conversation()
        os.remove(os.path.join(self.root, msgs[0].attachments[0].path))
        new = self.repo.branch(self.sid, msgs[2].id, 100)
        first = self.repo.messages(new.id)[0]
        self.assertEqual((first.text, first.attachments), ("[写真1枚] u1", ()))

    def test_branch_rejects_assistant_or_unknown_message(self):
        msgs = self.conversation()
        other = self.repo.start_session(1, 5).id
        self.repo.append(other, "user", "x", None, 6)
        foreign = self.repo.messages(other)[0].id
        for bad in (msgs[1].id, foreign, 9999):
            with self.assertRaises(ValueError):
                self.repo.branch(self.sid, bad, 100)
        self.assertEqual(len(self.repo.sessions()), 2)
        self.repo.delete_local(self.sid)
        with self.assertRaises(ValueError):
            self.repo.branch(self.sid, msgs[2].id, 100)

    def test_copy_attachments_for_draft(self):
        msgs = self.conversation()
        copies = self.repo.copy_attachments_for_draft(msgs[0].id)
        self.assertEqual(len(copies), 1)
        self.assertNotEqual(copies[0].path, msgs[0].attachments[0].path)
        self.assertEqual(self.files.read(copies[0].path), b"jpegdata")
        os.remove(os.path.join(self.root, msgs[0].attachments[0].path))
        self.assertEqual(self.repo.copy_attachments_for_draft(msgs[0].id), [])


if __name__ == "__main__":
    unittest.main()
