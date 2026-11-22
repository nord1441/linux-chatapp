import io
import os
import struct
import tempfile
import unittest
import zipfile

from characterchat import card
from characterchat.avatar import emotion as emo
from characterchat.character import Character


def write_files(root):
    model = os.path.join(root, "models", "mabc")
    os.makedirs(os.path.join(model, "tex"))
    open(os.path.join(model, "a.pmx"), "wb").write(b"PMX")
    open(os.path.join(model, "tex", "t.png"), "wb").write(b"png")
    os.makedirs(os.path.join(root, "motions"))
    idle = os.path.join(root, "motions", "0123456789abcdef-idle.vmd")
    act = os.path.join(root, "motions", "fedcba9876543210-wave.vmd")
    open(idle, "wb").write(b"i")
    open(act, "wb").write(b"w")
    return Character(5, "ミク", os.path.join(model, "a.pmx"), "元気", (idle,),
                     {"joy": emo.EmotionAction((emo.MorphSpec("笑い", 0.9),), act)}, 0.1, -0.2, 1.5, 30.0)


def make_card(root, png=None, **kw):
    c = write_files(root)
    out = io.BytesIO()
    card.export_card(c, root, png or card.solid_png(8, 8), out, **kw)
    return c, out.getvalue()


def raw_card(entries, version=1, manifest=None):
    """A card with arbitrary payload entries (to test hostile cards)."""
    b = io.BytesIO()
    b.write(card.solid_png(4, 4))
    start = b.tell()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr(card.MANIFEST, manifest if manifest is not None else
                   ('{"version":%d,"name":"x","persona":"p","x":0,"y":0,"scale":1,"rotYDeg":0,"modelPmx":null,'
                    '"idleVmds":[],"emotions":{}}' % version))
        for name, data in entries:
            z.writestr(name, data)
    b.write(card.footer(b.tell() - start))
    return b.getvalue()


class CardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = os.path.join(self.tmp.name, "src")
        self.dst = os.path.join(self.tmp.name, "dst")
        os.makedirs(self.src)
        os.makedirs(self.dst)

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, data):
        p = os.path.join(self.tmp.name, "c.png")
        open(p, "wb").write(data)
        return card.import_card(p, self.dst, new_token=lambda: "tok0000000000001")

    def leftovers(self):
        return [os.path.join(d, n) for d, _, fs in os.walk(self.dst) for n in fs]

    def test_card_is_a_png_with_footer_and_roundtrips(self):
        c, data = make_card(self.src)
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(card.payload_length(data[-16:]), len(data) - 16 - len(card.solid_png(8, 8)))
        got = self.load(data)
        self.assertEqual((got.id, got.display_name, got.persona, got.x, got.y, got.scale, got.rot_y_deg),
                         (0, "ミク", "元気", 0.1, -0.2, 1.5, 30.0))
        self.assertTrue(got.model_pmx.endswith(os.path.join("models", "mtok0000000000001", "a.pmx")))
        self.assertTrue(os.path.isfile(os.path.join(os.path.dirname(got.model_pmx), "tex", "t.png")))
        self.assertEqual(len(got.idle_vmds), 1)
        a = got.emotion_map["joy"]
        self.assertEqual(a.morphs, (emo.MorphSpec("笑い", 0.9),))
        self.assertEqual(open(a.action_vmd, "rb").read(), b"w")
        self.assertEqual(open(got.idle_vmds[0], "rb").read(), b"i")

    def test_import_twice_adds_independent_copies(self):
        _, data = make_card(self.src)
        p = os.path.join(self.tmp.name, "c.png")
        open(p, "wb").write(data)
        a = card.import_card(p, self.dst)
        b = card.import_card(p, self.dst)
        self.assertNotEqual(a.model_pmx, b.model_pmx)

    def test_no_model_card_has_only_settings(self):
        c = Character(1, "名前", None, "p")
        out = io.BytesIO()
        card.export_card(c, self.src, card.solid_png(4, 4), out)
        got = self.load(out.getvalue())
        self.assertIsNone(got.model_pmx)
        self.assertEqual(self.leftovers(), [])

    def test_files_outside_the_app_folders_are_left_out(self):
        outside = os.path.join(self.tmp.name, "evil.vmd")
        open(outside, "wb").write(b"x")
        c = Character(1, "n", None, "p", (outside,))
        out = io.BytesIO()
        card.export_card(c, self.src, card.solid_png(4, 4), out)
        self.assertEqual(self.load(out.getvalue()).idle_vmds, ())

    def test_too_large_export_writes_nothing(self):
        c = write_files(self.src)
        out = io.BytesIO()
        with self.assertRaises(card.CardError) as cm:
            card.export_card(c, self.src, card.solid_png(4, 4), out, limits={"model_bytes": 2})
        self.assertEqual(cm.exception.error, card.TOO_LARGE)
        self.assertEqual(out.getvalue(), b"")

    def rejects(self, data, error):
        with self.assertRaises(card.CardError) as cm:
            self.load(data)
        self.assertEqual(cm.exception.error, error)
        self.assertEqual(self.leftovers(), [])
        self.assertFalse(os.path.exists(os.path.join(self.dst, "models")) and os.listdir(os.path.join(self.dst, "models")))

    def test_not_a_card(self):
        self.rejects(card.solid_png(4, 4), card.NOT_A_CARD)
        self.rejects(b"", card.NOT_A_CARD)
        _, data = make_card(self.src)
        self.rejects(data[:-3], card.NOT_A_CARD)  # an image host that cut the tail
        self.rejects(data[:-16] + card.footer(10**9)[:8] + card.MAGIC, card.NOT_A_CARD)

    def test_unsupported_version(self):
        self.rejects(raw_card([], version=2), card.UNSUPPORTED_VERSION)

    def test_bad_manifest(self):
        self.rejects(raw_card([], manifest="{"), card.NOT_A_CARD)
        self.rejects(raw_card([], manifest='{"version":1}'), card.NOT_A_CARD)

    def test_path_traversal_and_odd_entries_are_rejected(self):
        for name in ("files/model/../../evil", "files/model//a", "files/model/", "files/model/a\\b", "files/motions/x/y.vmd",
                     "files/other/x", "../x", "/etc/passwd", "files/model/\x01"):
            self.rejects(raw_card([("files/model/a.pmx", b"p"), (name, b"x")]), card.NOT_A_CARD)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "evil")))

    def test_duplicate_entries_are_rejected(self):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.rejects(raw_card([("files/model/a.pmx", b"1"), ("files/model/a.pmx", b"2")]), card.NOT_A_CARD)

    def test_size_limits_clean_up(self):
        data = raw_card([("files/model/a.pmx", b"x" * 10), ("files/model/b.bin", b"y" * 10)])
        p = os.path.join(self.tmp.name, "c.png")
        open(p, "wb").write(data)
        with self.assertRaises(card.CardError) as cm:
            card.import_card(p, self.dst, limits={"model_bytes": 15})
        self.assertEqual(cm.exception.error, card.TOO_LARGE)
        self.assertEqual(self.leftovers(), [])
        with self.assertRaises(card.CardError):
            card.import_card(p, self.dst, limits={"model_files": 1})
        many = raw_card([(f"files/motions/{i}.vmd", b"") for i in range(5)])
        open(p, "wb").write(many)
        with self.assertRaises(card.CardError):
            card.import_card(p, self.dst, limits={"motion_files": 3})
        self.assertEqual(self.leftovers(), [])

    def test_unreferenced_files_are_dropped_and_settings_cleaned(self):
        m = ('{"version":1,"name":"\\u202eevil","persona":"a\\u0001b","x":9,"y":-9,"scale":0.0001,"rotYDeg":999,'
             '"modelPmx":"model/missing.pmx","idleVmds":["motions/gone.vmd"],"emotions":{"JOY":{"morphs":'
             '[{"name":"m","weight":5}],"actionVmd":null},"bogus":{"morphs":[],"actionVmd":null}}}')
        got = self.load(raw_card([("files/model/readme.txt", b"hi"), ("files/motions/orphan.vmd", b"o")], manifest=m))
        self.assertEqual((got.display_name, got.persona, got.x, got.y, got.scale, got.rot_y_deg), ("evil", "ab", 1.0, -1.0, 0.2, 180.0))
        self.assertIsNone(got.model_pmx)
        self.assertEqual(list(got.emotion_map), ["joy"])
        self.assertEqual(got.emotion_map["joy"].morphs, (emo.MorphSpec("m", 1.0),))
        self.assertEqual(self.leftovers(), [])  # nothing refers to the readme or the orphan motion

    def test_png_is_a_valid_image_for_viewers(self):
        import zlib
        png = card.solid_png(3, 2)
        self.assertEqual(png[8:12], struct.pack(">I", 13))
        self.assertTrue(png.endswith(b"IEND" + struct.pack(">I", zlib.crc32(b"IEND") & 0xFFFFFFFF)))


if __name__ == "__main__":
    unittest.main()
