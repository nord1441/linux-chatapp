"""Chat background: an imported image or video (copied into the app), or the default gradient (setting None)."""

import mimetypes
import os
import threading
import time

from .character import AssetImportError, TOO_LARGE, UNSUPPORTED, import_file, new_token
from .util import log

MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_VIDEO_BYTES = 200 * 1024 * 1024
MIN_ORPHAN_AGE = 24 * 3600
VIDEO_EXT = {"mp4", "webm", "mkv", "mov", "3gp"}
IMAGE_EXT = {"jpg", "jpeg", "png", "webp", "gif", "bmp", "heic"}


def resolve_type(mime, name):
    """VIDEO for video/* (or a video extension when there is no MIME type), else IMAGE."""
    if mime:
        return "VIDEO" if mime.startswith("video/") else "IMAGE"
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return "VIDEO" if ext in VIDEO_EXT else "IMAGE"


class BackgroundManager:
    def __init__(self, root, settings):
        self.dir = os.path.join(root, "backgrounds")
        self.settings = settings
        self._lock = threading.Lock()

    def set_from_file(self, path):
        with self._lock:
            name = os.path.basename(path)
            mime = mimetypes.guess_type(name)[0]
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if mime is not None and not (mime.startswith("image/") or mime.startswith("video/")):
                raise AssetImportError(UNSUPPORTED)
            if mime is None and ext not in VIDEO_EXT | IMAGE_EXT:
                raise AssetImportError(UNSUPPORTED)
            typ = resolve_type(mime, name)
            limit = MAX_VIDEO_BYTES if typ == "VIDEO" else MAX_IMAGE_BYTES
            try:
                if os.path.getsize(path) > limit:
                    raise AssetImportError(TOO_LARGE)
            except OSError:
                pass
            ext = ext if ext in VIDEO_EXT | IMAGE_EXT else ("mp4" if typ == "VIDEO" else "img")
            dest = import_file(path, self.dir, f"bg-{new_token()}.{'jpg' if ext == 'jpeg' else ext}", limit)
            self._commit((dest, typ))
            return dest, typ

    def reset(self):
        with self._lock:
            self._commit(None)

    def _commit(self, nxt):
        old = self.settings.background()
        self.settings.set_background(nxt)
        if old is not None and (nxt is None or old[0] != nxt[0]):
            self._delete_owned(old[0])

    def _delete_owned(self, path):
        try:
            if os.path.dirname(os.path.realpath(path)) == os.path.realpath(self.dir):
                os.unlink(path)
        except OSError as e:
            log("BackgroundManager", f"could not delete the previous background: {type(e).__name__}")

    def sweep_orphans(self):
        with self._lock:
            if not os.path.isdir(self.dir):
                return
            cur = self.settings.background()
            current = os.path.realpath(cur[0]) if cur else None
            cutoff = time.time() - MIN_ORPHAN_AGE
            n = 0
            for name in os.listdir(self.dir):
                f = os.path.join(self.dir, name)
                if os.path.realpath(f) != current and os.path.isfile(f) and os.path.getmtime(f) < cutoff:
                    try:
                        os.unlink(f)
                        n += 1
                    except OSError:
                        pass
            log("BackgroundManager", f"background sweep: {n} files removed")
