"""Imports a picked photo as a downscaled, rotation-corrected JPEG without EXIF metadata (GdkPixbuf)."""

import os
import uuid

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf  # noqa: E402

from ..util import log  # noqa: E402
from .attachments import NewAttachment  # noqa: E402

MAX_LONG_SIDE = 1568
JPEG_QUALITY = "85"


def target_size(width, height, max_long=MAX_LONG_SIDE):
    """Scales (width, height) down so the long side is at most max_long; never upscales."""
    long = max(width, height)
    if long <= max_long:
        return width, height
    scale = max_long / long
    return max(1, round(width * scale)), max(1, round(height * scale))


def _flatten_on_white(pixbuf):
    w, h = pixbuf.get_width(), pixbuf.get_height()
    dest = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, w, h)
    dest.fill(0xFFFFFFFF)
    pixbuf.composite(dest, 0, 0, w, h, 0, 0, 1, 1, GdkPixbuf.InterpType.NEAREST, 255)
    return dest


class PhotoImporter:
    def __init__(self, files):
        self.files = files

    def import_file(self, path):
        """A NewAttachment for the stored JPEG, or None when the file cannot be read as an image."""
        out = None
        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(path)
            pixbuf = pixbuf.apply_embedded_orientation() or pixbuf
            w, h = target_size(pixbuf.get_width(), pixbuf.get_height())
            if (w, h) != (pixbuf.get_width(), pixbuf.get_height()):
                pixbuf = pixbuf.scale_simple(w, h, GdkPixbuf.InterpType.BILINEAR)
            os.makedirs(self.files.root, exist_ok=True)
            name = uuid.uuid4().hex + ".jpg"
            out = self.files.full_path(name)
            if pixbuf.get_has_alpha():
                pixbuf = _flatten_on_white(pixbuf)  # JPEG has no alpha channel
            pixbuf.savev(out, "jpeg", ["quality"], [JPEG_QUALITY])
            return NewAttachment(name, "image/jpeg", pixbuf.get_width(), pixbuf.get_height())
        except Exception as e:  # noqa: BLE001 - one unreadable photo must not break the chat
            log("PhotoImporter", f"import failed: {type(e).__name__}")
            if out is not None:
                try:
                    os.remove(out)
                except OSError:
                    pass
            return None

    def discard(self, a):
        self.files.delete(a.path)
