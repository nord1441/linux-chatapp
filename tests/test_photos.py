import os
import struct
import tempfile
import unittest

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf  # noqa: E402

from characterchat.chat.attachments import AttachmentFiles  # noqa: E402
from characterchat.chat.photos import PhotoImporter, target_size  # noqa: E402


def make_image(path, w, h, fmt="png"):
    p = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, w, h)
    p.fill(0x336699FF)
    p.savev(path, fmt, [], [])


def with_exif_orientation(jpeg_bytes, orientation):
    """Inserts an EXIF APP1 segment (little-endian TIFF, one IFD0 entry: Orientation) right after SOI."""
    ifd = struct.pack("<H", 1) + struct.pack("<HHIHH", 0x0112, 3, 1, orientation, 0) + struct.pack("<I", 0)
    tiff = b"II*\x00" + struct.pack("<I", 8) + ifd
    body = b"Exif\x00\x00" + tiff
    return jpeg_bytes[:2] + b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body + jpeg_bytes[2:]


class TargetSizeTest(unittest.TestCase):
    def test_target_size(self):
        self.assertEqual(target_size(3000, 1000), (1568, 523))
        self.assertEqual(target_size(800, 600), (800, 600))
        self.assertEqual(target_size(1, 5000), (1, 1568))


class PhotoImporterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.files = AttachmentFiles(os.path.join(self.tmp.name, "att"))
        self.importer = PhotoImporter(self.files)

    def tearDown(self):
        self.tmp.cleanup()

    def src(self, name="s.png"):
        return os.path.join(self.tmp.name, name)

    def test_import_downscales_and_converts_to_jpeg(self):
        make_image(self.src(), 3000, 1000)
        a = self.importer.import_file(self.src())
        self.assertEqual((a.width, a.height, a.mime_type), (1568, 523, "image/jpeg"))
        self.assertTrue(a.path.endswith(".jpg"))
        out = GdkPixbuf.Pixbuf.new_from_file(self.files.full_path(a.path))
        self.assertEqual((out.get_width(), out.get_height()), (1568, 523))

    def test_small_image_is_not_upscaled(self):
        make_image(self.src(), 40, 20)
        a = self.importer.import_file(self.src())
        self.assertEqual((a.width, a.height), (40, 20))

    def test_exif_orientation_applied_and_exif_removed(self):
        make_image(self.src("o.jpg"), 40, 20, "jpeg")
        with open(self.src("o.jpg"), "rb") as f:
            data = f.read()
        with open(self.src("o.jpg"), "wb") as f:
            f.write(with_exif_orientation(data, 6))
        a = self.importer.import_file(self.src("o.jpg"))
        self.assertEqual((a.width, a.height), (20, 40))
        self.assertNotIn(b"Exif", self.files.read(a.path))

    def test_transparent_png_is_flattened(self):
        pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 30, 10)
        pb.fill(0x00000000)
        pb.savev(self.src("a.png"), "png", [], [])
        a = self.importer.import_file(self.src("a.png"))
        self.assertEqual((a.width, a.height), (30, 10))

    def test_not_an_image_returns_none_and_leaves_nothing(self):
        with open(self.src("t.txt"), "w") as f:
            f.write("hello")
        open(self.src("empty.png"), "wb").close()
        for p in (self.src("t.txt"), self.src("empty.png"), self.src("missing.png")):
            self.assertIsNone(self.importer.import_file(p))
        self.assertEqual(self.files.list(), [])

    def test_discard_deletes_the_file(self):
        make_image(self.src(), 40, 20)
        a = self.importer.import_file(self.src())
        self.importer.discard(a)
        self.assertEqual(self.files.list(), [])


if __name__ == "__main__":
    unittest.main()
