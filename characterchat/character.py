"""Characters: domain model, repository (SQLite) and the files each character owns (imported model / motions)."""

import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field, replace

from .avatar import emotion as emo
from .util import log

NAME_MAX = 40
PERSONA_MAX = 2000
MORPH_NAME_MAX = 100
MAX_MORPH_ROWS = 8
MAX_IDLE_MOTIONS = 20
X_RANGE = (-1.0, 1.0)
Y_RANGE = (-1.0, 1.0)
SCALE_RANGE = (0.2, 3.0)
ROT_RANGE = (-180.0, 180.0)


@dataclass(frozen=True)
class Character:
    id: int
    display_name: str
    model_pmx: str = None
    persona: str = ""
    idle_vmds: tuple = ()
    emotion_map: dict = field(default_factory=dict)
    x: float = 0.0
    y: float = 0.0
    scale: float = 1.0
    rot_y_deg: float = 0.0

    def asset_paths(self):
        paths = ([self.model_pmx] if self.model_pmx else []) + list(self.idle_vmds) + \
            [a.action_vmd for a in self.emotion_map.values() if a.action_vmd]
        return list(dict.fromkeys(paths))

    def __hash__(self):
        return hash((self.id, self.display_name))


def _is_bad(ch):
    o = ord(ch)
    return (o < 0x20 or 0x7F <= o <= 0x9F or ch in "  ​﻿" or 0x202A <= o <= 0x202E
            or 0x2066 <= o <= 0x2069)


def sanitize_persona(raw):
    """Line breaks kept (CR/CRLF -> LF), other control / bidi-override characters removed, cut to PERSONA_MAX."""
    out = []
    i = 0
    while i < len(raw) and len(out) < PERSONA_MAX:
        ch = raw[i]
        if ch == "\r":
            out.append("\n")
            if i + 1 < len(raw) and raw[i + 1] == "\n":
                i += 1
        elif ch == "\n":
            out.append("\n")
        elif not _is_bad(ch):
            out.append(ch)
        i += 1
    return "".join(out)


def sanitize_line(raw, max_len):
    return "".join(c for c in raw if not _is_bad(c))[:max_len]


def clamp(v, rng):
    try:
        v = float(v)
    except Exception:
        return 0.0
    if v != v:
        return 0.0
    return min(max(v, rng[0]), rng[1])


class CharacterRepository:
    def __init__(self, db):
        self.db = db

    @staticmethod
    def _domain(r):
        return Character(r["id"], r["displayName"], r["modelPmx"], r["persona"], tuple(emo.decode_list(r["idleVmdsJson"])),
                         emo.decode_map(r["emotionMapJson"]), r["x"], r["y"], r["scale"], r["rotYDeg"])

    def all(self):
        return [self._domain(r) for r in self.db.query("SELECT * FROM characters ORDER BY id")]

    def get(self, cid):
        r = self.db.one("SELECT * FROM characters WHERE id = ?", (cid,))
        return self._domain(r) if r else None

    def save(self, c):
        """Inserts (id 0) or updates; returns the row id."""
        vals = (c.display_name, c.model_pmx, c.persona, emo.encode_list(c.idle_vmds), emo.encode_map(c.emotion_map),
                c.x, c.y, c.scale, c.rot_y_deg)
        if c.id:
            self.db.execute("UPDATE characters SET displayName=?, modelPmx=?, persona=?, idleVmdsJson=?, emotionMapJson=?, "
                            "x=?, y=?, scale=?, rotYDeg=? WHERE id=?", vals + (c.id,), table="characters")
            return c.id
        cur = self.db.execute("INSERT INTO characters (displayName, modelPmx, persona, idleVmdsJson, emotionMapJson, x, y, scale, rotYDeg) "
                              "VALUES (?,?,?,?,?,?,?,?,?)", vals, table="characters")
        return cur.lastrowid

    def delete(self, cid):
        self.db.execute("DELETE FROM characters WHERE id = ?", (cid,), table="characters")

    def asset_refs(self):
        """(rows, paths) from a strict decode of every row, or None if any row is not strictly decodable."""
        try:
            rows = self.db.query("SELECT * FROM characters")
            paths = set()
            for r in rows:
                if r["modelPmx"]:
                    paths.add(r["modelPmx"])
                paths.update(emo.decode_list_strict(r["idleVmdsJson"]))
                for a in emo.decode_map_strict(r["emotionMapJson"]).values():
                    if a.action_vmd:
                        paths.add(a.action_vmd)
            return len(rows), paths
        except Exception:
            return None


# ---- imports -------------------------------------------------------------------------------------------------------

NO_PMX, INVALID_PATH, TOO_LARGE, UNSUPPORTED, IO = "NO_PMX", "INVALID_PATH", "TOO_LARGE", "UNSUPPORTED", "IO"


class AssetImportError(Exception):
    def __init__(self, error):
        super().__init__(error)
        self.error = error


MAX_FILES = 5000
MAX_TREE_BYTES = 1500 * 1024 * 1024
MAX_MOTION_BYTES = 64 * 1024 * 1024
MIN_ORPHAN_AGE = 24 * 3600


def new_token():
    return uuid.uuid4().hex[:16]


def copy_limited(src_path, dst_path, limit):
    copied = 0
    with open(src_path, "rb") as src, open(dst_path, "wb") as dst:
        while True:
            buf = src.read(64 * 1024)
            if not buf:
                return copied
            copied += len(buf)
            if copied > limit:
                raise AssetImportError(TOO_LARGE)
            dst.write(buf)


def import_file(src_path, dest_dir, file_name, max_bytes):
    """Copies one file into dest_dir/file_name via a .part file; returns the absolute destination path."""
    if "/" in file_name or "\\" in file_name or file_name in ("", "..", "."):
        raise AssetImportError(INVALID_PATH)
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, file_name)
    part = dest + ".part"
    try:
        copy_limited(src_path, part, max_bytes)
        os.replace(part, dest)
    except AssetImportError:
        _unlink(part)
        raise
    except OSError:
        _unlink(part)
        raise AssetImportError(IO) from None
    return os.path.abspath(dest)


def _unlink(p):
    try:
        os.unlink(p)
    except OSError:
        pass


class CharacterAssets:
    """Imports and removes the files a character owns (`<data>/models/<token>/…`, `<data>/motions/<token>-<name>.vmd`)."""

    def __init__(self, root, characters, settings):
        self.root = root
        self.characters = characters
        self.settings = settings
        self.models_root = os.path.join(root, "models")
        self.motions_root = os.path.join(root, "motions")
        self.gate = threading.Lock()  # the start-up sweep holds it; imports wait for it

    def import_model(self, folder):
        """Copies a PMX folder (structure kept so textures resolve); returns the first .pmx path found."""
        with self.gate:
            pass
        dest_root = os.path.join(self.models_root, "m" + new_token())
        os.makedirs(dest_root)
        root_real = os.path.realpath(dest_root)
        pmx = None
        files = 0
        total = 0
        try:
            for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
                dirnames.sort()
                rel = os.path.relpath(dirpath, folder)
                target_dir = dest_root if rel == "." else os.path.join(dest_root, rel)
                if not os.path.realpath(target_dir).startswith(root_real):
                    raise AssetImportError(INVALID_PATH)
                os.makedirs(target_dir, exist_ok=True)
                for name in sorted(filenames):
                    if "/" in name or "\\" in name or name == "..":
                        raise AssetImportError(INVALID_PATH)
                    src = os.path.join(dirpath, name)
                    if os.path.islink(src) or not os.path.isfile(src):
                        continue
                    files += 1
                    if files > MAX_FILES:
                        raise AssetImportError(TOO_LARGE)
                    target = os.path.join(target_dir, name)
                    total += copy_limited(src, target, MAX_TREE_BYTES - total)
                    if pmx is None and name.lower().endswith(".pmx"):
                        pmx = os.path.abspath(target)
            if pmx is None:
                raise AssetImportError(NO_PMX)
            return pmx
        except BaseException as e:
            shutil.rmtree(dest_root, ignore_errors=True)
            if isinstance(e, AssetImportError):
                raise
            if isinstance(e, OSError):
                raise AssetImportError(IO) from None
            raise

    def motion_file_name(self, display_name):
        base = display_name.rsplit(".", 1)[0] if "." in display_name else display_name
        base = "".join(c for c in base if c.isalnum() or c in "_-")[:40] or "motion"
        return f"{new_token()}-{base}.vmd"

    def import_motion(self, path):
        with self.gate:
            pass
        return import_file(path, self.motions_root, self.motion_file_name(os.path.basename(path)), MAX_MOTION_BYTES)

    def delete_character(self, cid):
        c = self.characters.get(cid)
        if c is None:
            return
        self.characters.delete(cid)
        if self.settings.selected_character_id() == cid:
            self.settings.set_selected_character_id(None)
        self.release_assets(c.asset_paths())

    def release_assets(self, paths):
        """Deletes paths no stored character references any more (nothing when a row cannot be decoded strictly)."""
        if not paths:
            return
        refs = self.characters.asset_refs()
        if refs is None:
            return
        keep = {t for t in map(self._target_of, refs[1]) if t}
        for t in {t for t in map(self._target_of, paths) if t}:
            if t not in keep:
                self._delete(t)

    def sweep_orphans(self):
        with self.gate:
            refs = self.characters.asset_refs()
            if refs is None:
                log("CharacterAssets", "sweep skipped: character rows not strictly decodable")
                return
            found = []
            for d in (self.models_root, self.motions_root):
                if os.path.isdir(d):
                    found += [os.path.join(d, n) for n in os.listdir(d)]
            if refs[0] == 0 and found:
                log("CharacterAssets", f"sweep skipped: no characters but {len(found)} entries")
                return
            keep = {t for t in map(self._target_of, refs[1]) if t}
            cutoff = time.time() - MIN_ORPHAN_AGE
            n = 0
            for t in {t for t in map(self._target_of, found) if t}:
                if t not in keep and os.path.getmtime(t) < cutoff:
                    self._delete(t)
                    n += 1
            log("CharacterAssets", f"sweep: {n} orphan entries removed")

    def _target_of(self, path):
        """The deleted unit for path: models/<dir> or motions/<file>; None when not ours."""
        try:
            f = os.path.realpath(path)
            models = os.path.realpath(self.models_root)
            motions = os.path.realpath(self.motions_root)
            if f.startswith(models + os.sep):
                return os.path.join(models, os.path.relpath(f, models).split(os.sep)[0])
            if f.startswith(motions + os.sep):
                return f
        except Exception:
            pass
        return None

    def is_inside_models(self, path):
        t = self._target_of(path)
        return t is not None and os.path.dirname(t) == os.path.realpath(self.models_root)

    @staticmethod
    def _delete(t):
        try:
            if os.path.isdir(t):
                shutil.rmtree(t)
            else:
                os.unlink(t)
        except OSError as e:
            log("CharacterAssets", f"could not delete an imported asset: {type(e).__name__}")


