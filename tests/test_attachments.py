import os
import tempfile
import time
import unittest

from characterchat.chat.attachments import AttachmentFiles, NewAttachment
from characterchat.chat.photo_text import placeholder
from characterchat.chat.repository import ChatRepository
from characterchat.data.db import Database
from characterchat.llm.types import Assistant, User


class AttachmentTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "attachments")
        self.files = AttachmentFiles(self.root)
        self.db = Database()
        self.repo = ChatRepository(self.db, self.files)
        self.sid = self.repo.start_session(1, 1).id

    def tearDown(self):
        self.tmp.cleanup()

    def photo(self, name="a.jpg", data=b"jpegdata"):
        os.makedirs(self.root, exist_ok=True)
        with open(os.path.join(self.root, name), "wb") as f:
            f.write(data)
        return NewAttachment(name, "image/jpeg", 10, 20)

    def say(self, role, text, now, photos=()):
        self.repo.append(self.sid, role, text, None, now, attachments=photos)


class PlaceholderTest(unittest.TestCase):
    def test_placeholder_forms(self):
        self.assertEqual(placeholder(0, "a"), "a")
        self.assertEqual(placeholder(2, ""), "[写真2枚]")
        self.assertEqual(placeholder(1, "どう？"), "[写真1枚] どう？")


class AttachmentRepositoryTest(AttachmentTestBase):
    def test_append_with_photos_roundtrip(self):
        self.say("user", "これ", 2, [self.photo("a.jpg"), self.photo("b.jpg")])
        att = self.repo.messages(self.sid)[0].attachments
        self.assertEqual([a.path for a in att], ["a.jpg", "b.jpg"])
        self.assertEqual((att[0].mime_type, att[0].width, att[0].height), ("image/jpeg", 10, 20))

    def test_to_history_sends_only_recent_user_turns_as_images(self):
        for i in range(4):
            self.say("user", f"q{i}", 10 + 2 * i, [self.photo(f"p{i}.jpg")])
            self.say("assistant", f"a{i}", 11 + 2 * i)
        users = [m for m in self.repo.to_history(self.sid, True) if isinstance(m, User)]
        self.assertEqual([len(u.images) for u in users], [0, 0, 1, 1])
        self.assertEqual(users[0].text, "[写真1枚] q0")
        self.assertEqual(users[3].text, "q3")
        self.assertEqual(users[3].images[0].mime_type, "image/jpeg")

    def test_to_history_without_image_support_uses_placeholders(self):
        self.say("user", "", 2, [self.photo()])
        self.say("assistant", "へえ", 3)
        h = self.repo.to_history(self.sid, False)
        self.assertEqual(h[0], User("[写真1枚]"))
        self.assertIsInstance(h[1], Assistant)

    def test_missing_photo_file_becomes_placeholder(self):
        self.say("user", "本文", 2, [self.photo("gone.jpg")])
        os.remove(os.path.join(self.root, "gone.jpg"))
        self.assertEqual(self.repo.to_history(self.sid, True), [User("[写真1枚] 本文")])

    def test_delete_local_removes_files(self):
        self.say("user", "x", 2, [self.photo("a.jpg")])
        self.repo.delete_local(self.sid)
        self.assertEqual(self.files.list(), [])
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM attachments"), 0)

    def test_append_to_unknown_session_leaves_files_alone(self):
        self.repo.append(999, "user", "x", None, 2, attachments=[self.photo("keep.jpg")])
        self.assertEqual(self.files.list(), ["keep.jpg"])

    def test_sweep_removes_only_unreferenced_old_files(self):
        self.say("user", "x", 2, [self.photo("used.jpg")])
        self.photo("old.jpg")
        self.photo("fresh.jpg")
        old = time.time() - 7200
        os.utime(os.path.join(self.root, "old.jpg"), (old, old))
        os.utime(os.path.join(self.root, "used.jpg"), (old, old))
        self.repo.sweep_orphan_attachments(int((time.time() - 3600) * 1000))
        self.assertEqual(sorted(self.files.list()), ["fresh.jpg", "used.jpg"])


class AttachmentFilesTest(AttachmentTestBase):
    def test_files_reject_path_traversal(self):
        for bad in ("../x", "a/b.jpg", ""):
            with self.assertRaises(ValueError):
                self.files.read(bad)

    def test_copy_makes_independent_file(self):
        self.photo("a.jpg", b"abc")
        name = self.files.copy("a.jpg")
        self.assertNotEqual(name, "a.jpg")
        self.assertEqual(self.files.read(name), b"abc")
        self.files.delete("a.jpg")
        self.assertEqual(self.files.read(name), b"abc")


class ContainerSweepTest(unittest.TestCase):
    def test_container_sweeps_orphans_on_start(self):
        from characterchat.container import AppContainer
        from characterchat.data.secrets import MemorySecretStore

        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "attachments")
            os.makedirs(root)
            for name in ("old.jpg", "fresh.jpg"):
                open(os.path.join(root, name), "wb").write(b"x")
            old = time.time() - 7200
            os.utime(os.path.join(root, "old.jpg"), (old, old))
            AppContainer(MemorySecretStore(), data_root=tmp, in_memory=True)
            for _ in range(200):
                if not os.path.exists(os.path.join(root, "old.jpg")):
                    break
                time.sleep(0.01)
            self.assertEqual(sorted(os.listdir(root)), ["fresh.jpg"])


if __name__ == "__main__":
    unittest.main()
