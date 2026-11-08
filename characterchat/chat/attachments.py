"""Photo files owned by chat messages. A path is always a bare file name directly under the root."""

import os
import shutil
import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class NewAttachment:
    path: str
    mime_type: str
    width: int
    height: int


@dataclass(frozen=True)
class AttachmentRow:
    id: int
    path: str
    mime_type: str
    width: int
    height: int


class AttachmentFiles:
    def __init__(self, root):
        self.root = root

    def full_path(self, name):
        if not name or name != os.path.basename(name) or name in (".", ".."):
            raise ValueError(f"Not a bare file name: {name!r}")
        return os.path.join(self.root, name)

    def read(self, name):
        with open(self.full_path(name), "rb") as f:
            return f.read()

    def copy(self, name):
        src = self.full_path(name)
        ext = os.path.splitext(name)[1]
        new = uuid.uuid4().hex + ext
        os.makedirs(self.root, exist_ok=True)
        shutil.copyfile(src, os.path.join(self.root, new))
        return new

    def delete(self, name):
        try:
            os.remove(self.full_path(name))
        except FileNotFoundError:
            pass

    def list(self):
        try:
            return os.listdir(self.root)
        except FileNotFoundError:
            return []

    def mtime_ms(self, name):
        try:
            return int(os.path.getmtime(self.full_path(name)) * 1000)
        except OSError:
            return 0
