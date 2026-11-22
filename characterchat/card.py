"""Character cards: one character (settings + model + motions) in a single PNG, the same format as the Android app.

A card is `[PNG][ZIP payload][footer]`. The footer is the payload length (8 bytes, little endian) and MAGIC; the reader
finds the payload from the last 16 bytes only. The payload is a ZIP with `card.json` first, then `files/model/...` (the
model folder) and `files/motions/<n>-<name>.vmd`. A card never holds keys, tokens, conversations, memory or the
background. Import always creates a NEW character; every file it created is removed again when anything fails.
"""

import json
import os
import shutil
import struct
import zipfile
import zlib
from dataclasses import replace

from . import character as ch
from .avatar import emotion as emo

VERSION = 1
FOOTER_SIZE = 16
MAGIC = b"CCCARD01"
MANIFEST = "card.json"
MODEL_DIR = "files/model/"
MOTION_DIR = "files/motions/"

MODEL_MAX_FILES = 5_000
MODEL_MAX_BYTES = 1_500 * 1024 * 1024
MOTION_MAX_BYTES = 64 * 1024 * 1024
MOTION_MAX_FILES = 100  # idle motions (20) + one action per emotion (7) is the most a character uses
CARD_MAX_BYTES = 2 * 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 1 << 20

NOT_A_CARD, UNSUPPORTED_VERSION, TOO_LARGE, NO_SPACE, IO, SNAPSHOT_FAILED = (
    "NOT_A_CARD", "UNSUPPORTED_VERSION", "TOO_LARGE", "NO_SPACE", "IO", "SNAPSHOT_FAILED")

# What the screens show (fixed texts: exception messages never leave this layer).
PROBLEM_TEXT = {
    NOT_A_CARD: "キャラクターカードではありません（画像が再圧縮されていないか確認してください）",
    UNSUPPORTED_VERSION: "新しい形式のカードです。アプリを更新してください",
    TOO_LARGE: "サイズが大きすぎて扱えません",
    NO_SPACE: "空き容量が足りません",
    IO: "読み書きに失敗しました",
    SNAPSHOT_FAILED: "カードの絵を作れませんでした",
}


class CardError(Exception):
    def __init__(self, error):
        super().__init__(error)
        self.error = error


def _io_error(e):
    return CardError(NO_SPACE if getattr(e, "errno", None) == 28 else IO)


def footer(payload_length):
    return struct.pack("<Q", payload_length) + MAGIC


def payload_length(raw):
    """The payload length stored in a 16-byte footer, or None when the magic is wrong."""
    if len(raw) != FOOTER_SIZE or raw[8:] != MAGIC:
        return None
    return struct.unpack("<Q", raw[:8])[0]


def solid_png(width=512, height=768, top=(0x1B, 0x2A, 0x49), bottom=(0x6A, 0x4C, 0x93)):
    """A plain vertical-gradient PNG (no dependencies): the card picture when nothing can be drawn."""
    rows = []
    for y in range(height):
        t = y / max(1, height - 1)
        px = bytes(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)) * width
        rows.append(b"\x00" + px)

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b""))


# ---- manifest -------------------------------------------------------------------------------------------------------

def encode_manifest(c, model_ref, idle, emotions):
    return json.dumps({
        "version": VERSION, "name": c.display_name, "persona": c.persona, "x": c.x, "y": c.y, "scale": c.scale,
        "rotYDeg": c.rot_y_deg, "modelPmx": model_ref, "idleVmds": idle, "emotions": emotions,
    }, ensure_ascii=False).encode("utf-8")


def decode_manifest(raw):
    try:
        m = json.loads(raw.decode("utf-8"))
        if not isinstance(m, dict) or isinstance(m.get("version"), bool) or not isinstance(m.get("version"), int):
            raise ValueError
        if m["version"] > VERSION:
            raise CardError(UNSUPPORTED_VERSION)
        if not isinstance(m.get("name"), str) or not isinstance(m.get("persona"), str):
            raise ValueError
        for k in ("x", "y", "scale", "rotYDeg"):
            if isinstance(m.get(k), bool) or not isinstance(m.get(k), (int, float)):
                raise ValueError
        if m.get("modelPmx") is not None and not isinstance(m["modelPmx"], str):
            raise ValueError
        if not isinstance(m.get("idleVmds"), list) or not all(isinstance(v, str) for v in m["idleVmds"]):
            raise ValueError
        if not isinstance(m.get("emotions"), dict):
            raise ValueError
        for e in m["emotions"].values():
            if not isinstance(e, dict) or not isinstance(e.get("morphs"), list):
                raise ValueError
            if e.get("actionVmd") is not None and not isinstance(e["actionVmd"], str):
                raise ValueError
            for r in e["morphs"]:
                if not isinstance(r, dict) or not isinstance(r.get("name"), str) \
                        or isinstance(r.get("weight"), bool) or not isinstance(r.get("weight"), (int, float)):
                    raise ValueError
        return m
    except CardError:
        raise
    except Exception:
        raise CardError(NOT_A_CARD) from None


def valid_entry_path(path):
    """`files/model/<path>` or `files/motions/<name>` (one segment): no empty, `.`/`..` segment, backslash, control
    character, leading or trailing slash."""
    if path.startswith(MODEL_DIR):
        rest, single = path[len(MODEL_DIR):], False
    elif path.startswith(MOTION_DIR):
        rest, single = path[len(MOTION_DIR):], True
    else:
        return False
    if not rest or any(c == "\\" or ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in rest):
        return False
    segs = rest.split("/")
    if any(s in ("", ".", "..") for s in segs):
        return False
    return not (single and len(segs) != 1)


# ---- export ---------------------------------------------------------------------------------------------------------

def _inside(path, root):
    root = os.path.realpath(root)
    return os.path.realpath(path).startswith(root + os.sep)


def _motion_base(file_name):
    import re
    base = re.sub(r"^[0-9a-f]{16}-", "", file_name.rsplit(".", 1)[0] if "." in file_name else file_name)
    return "".join(c for c in base if c.isalnum() or c in "_-")[:40] or "motion"


def export_card(character, files_root, png, out, limits=None):
    """Writes the card of [character] to the binary file object [out]. Raises CardError only. The limits are checked
    BEFORE the first byte is written, so a character that is too big produces nothing."""
    lim = {"model_files": MODEL_MAX_FILES, "model_bytes": MODEL_MAX_BYTES, "motion_files": MOTION_MAX_FILES,
           "motion_bytes": MOTION_MAX_BYTES, "card_bytes": CARD_MAX_BYTES}
    lim.update(limits or {})
    try:
        entries = []  # (zip path, file path)
        total = 0
        model_ref = None
        models_root = os.path.realpath(os.path.join(files_root, "models"))
        pmx = os.path.realpath(character.model_pmx) if character.model_pmx else None
        if pmx and os.path.isfile(pmx) and pmx.startswith(models_root + os.sep):
            token = os.path.relpath(pmx, models_root).split(os.sep)[0]
            model_root = os.path.join(models_root, token)
            files = 0
            size = 0
            for dirpath, dirnames, filenames in os.walk(model_root, followlinks=False):
                dirnames.sort()
                for name in sorted(filenames):
                    f = os.path.join(dirpath, name)
                    if os.path.islink(f) or not os.path.isfile(f) or not _inside(f, model_root):
                        continue
                    files += 1
                    if files > lim["model_files"]:
                        raise CardError(TOO_LARGE)
                    size += os.path.getsize(f)
                    if size > lim["model_bytes"]:
                        raise CardError(TOO_LARGE)
                    entries.append((MODEL_DIR + os.path.relpath(f, model_root).replace(os.sep, "/"), f))
            model_ref = "model/" + os.path.relpath(pmx, model_root).replace(os.sep, "/")
            total += size
        motions_root = os.path.join(files_root, "motions")
        refs = {}

        def ref(path):
            f = os.path.realpath(path)
            if not os.path.isfile(f) or not _inside(f, motions_root):
                return None
            if f not in refs:
                nonlocal total
                if len(refs) + 1 > lim["motion_files"]:
                    raise CardError(TOO_LARGE)
                size = os.path.getsize(f)
                if size > lim["motion_bytes"]:
                    raise CardError(TOO_LARGE)
                total += size
                name = f"{len(refs)}-{_motion_base(os.path.basename(f))}.vmd"
                entries.append((MOTION_DIR + name, f))
                refs[f] = "motions/" + name
            return refs[f]

        idle = list(dict.fromkeys(r for r in map(ref, character.idle_vmds) if r))
        emotions = {}
        for e, a in character.emotion_map.items():
            action = ref(a.action_vmd) if a.action_vmd else None
            if a.morphs or action:
                emotions[e] = {"morphs": [{"name": m.name, "weight": m.weight} for m in a.morphs], "actionVmd": action}
        if total > lim["card_bytes"]:
            raise CardError(TOO_LARGE)

        out.write(png)
        start = out.tell()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED, allowZip64=True) as z:  # textures and motions are already compressed
            z.writestr(MANIFEST, encode_manifest(character, model_ref, idle, emotions))
            for zpath, f in entries:
                with open(f, "rb") as src, z.open(zpath, "w", force_zip64=True) as dst:
                    shutil.copyfileobj(src, dst, 64 * 1024)
        out.write(footer(out.tell() - start))
    except CardError:
        raise
    except OSError as e:
        raise _io_error(e) from None
    except zipfile.BadZipFile:
        raise CardError(IO) from None


# ---- import ---------------------------------------------------------------------------------------------------------

def _open_card(f):
    """(ZipFile limited to the payload, manifest). NOT_A_CARD when the footer, payload or card.json is not ours."""
    try:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        if size < FOOTER_SIZE:
            raise CardError(NOT_A_CARD)
        f.seek(size - FOOTER_SIZE)
        length = payload_length(f.read(FOOTER_SIZE))
        if length is None or length <= 0 or length > size - FOOTER_SIZE:
            raise CardError(NOT_A_CARD)
        start = size - FOOTER_SIZE - length
        z = zipfile.ZipFile(_Window(f, start, length))
        first = z.infolist()[0] if z.infolist() else None
        if first is None or first.filename != MANIFEST or first.file_size > MAX_MANIFEST_BYTES:
            raise CardError(NOT_A_CARD)
        with z.open(first) as m:
            return z, decode_manifest(m.read(MAX_MANIFEST_BYTES + 1))
    except CardError:
        raise
    except (zipfile.BadZipFile, ValueError, IndexError, KeyError, NotImplementedError, RuntimeError, zlib.error):
        raise CardError(NOT_A_CARD) from None
    except OSError as e:
        raise _io_error(e) from None


class _Window:
    """A read-only seekable view of f[start:start+length] (ZipFile reads the payload without the PNG in front)."""

    def __init__(self, f, start, length):
        self.f, self.start, self.length, self.pos = f, start, length, 0

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, off, whence=os.SEEK_SET):
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self.pos, os.SEEK_END: self.length}[whence]
        self.pos = min(max(base + off, 0), self.length)
        return self.pos

    def read(self, n=-1):
        left = self.length - self.pos
        n = left if n is None or n < 0 else min(n, left)
        self.f.seek(self.start + self.pos)
        data = self.f.read(n)
        self.pos += len(data)
        return data


def import_card(path, files_root, new_token=None, limits=None, checkpoint=lambda: None):
    """Turns the card file at [path] into a NEW, unsaved Character: model folder -> models/m<token>/, motions ->
    motions/<token>-<n>-<name>.vmd. Raises CardError; whatever was created is removed again on any failure."""
    lim = {"model_files": MODEL_MAX_FILES, "model_bytes": MODEL_MAX_BYTES, "motion_files": MOTION_MAX_FILES,
           "motion_bytes": MOTION_MAX_BYTES, "card_bytes": CARD_MAX_BYTES}
    lim.update(limits or {})
    token = (new_token or ch.new_token)()
    created = []
    try:
        with open(path, "rb") as f:
            return _do_import(f, files_root, token, lim, checkpoint, created)
    except BaseException as e:
        for p in reversed(created):
            shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else _unlink(p)
        if isinstance(e, CardError):
            raise
        if isinstance(e, OSError):
            raise _io_error(e) from None
        if isinstance(e, Exception):
            raise CardError(IO) from None
        raise


def _unlink(p):
    try:
        os.unlink(p)
    except OSError:
        pass


def _copy_limited(src, target, limit, checkpoint):
    total = 0
    with open(target, "wb") as out:
        while True:
            checkpoint()
            buf = src.read(64 * 1024)
            if not buf:
                return total
            total += len(buf)
            if total > limit:
                raise CardError(TOO_LARGE)
            out.write(buf)


def _do_import(f, files_root, token, lim, checkpoint, created):
    z, m = _open_card(f)
    model_dir = os.path.join(files_root, "models", "m" + token)
    motions_dir = os.path.join(files_root, "motions")
    model_files, motion_files, seen = {}, {}, set()
    card_bytes = model_bytes = motion_index = 0
    for info in z.infolist():
        checkpoint()
        path = info.filename
        if path == MANIFEST:
            continue
        if not valid_entry_path(path) or path in seen or info.is_dir():
            raise CardError(NOT_A_CARD)
        seen.add(path)
        with z.open(info) as data:
            if path.startswith(MODEL_DIR):
                rel = path[len(MODEL_DIR):]
                if len(model_files) + 1 > lim["model_files"]:
                    raise CardError(TOO_LARGE)
                target = os.path.join(model_dir, *rel.split("/"))
                if not _inside(target, model_dir):
                    raise CardError(NOT_A_CARD)
                if not os.path.exists(model_dir):
                    os.makedirs(model_dir)
                    created.append(model_dir)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                n = _copy_limited(data, target, min(lim["model_bytes"] - model_bytes, lim["card_bytes"] - card_bytes), checkpoint)
                model_bytes += n
                card_bytes += n
                model_files["model/" + rel] = target
            else:
                if len(motion_files) + 1 > lim["motion_files"]:  # empty files escape the byte limits
                    raise CardError(TOO_LARGE)
                name = path[len(MOTION_DIR):]
                base = "".join(c for c in name.rsplit(".", 1)[0] if c.isalnum() or c in "_-")[:40] or "motion"
                target = os.path.join(motions_dir, f"{token}-{motion_index}-{base}.vmd")
                motion_index += 1
                os.makedirs(motions_dir, exist_ok=True)
                created.append(target)
                n = _copy_limited(data, target, min(lim["motion_bytes"], lim["card_bytes"] - card_bytes), checkpoint)
                card_bytes += n
                motion_files["motions/" + name] = target
    character = _build_character(m, model_files, motion_files)
    # Tidy: files nothing refers to (a model whose .pmx entry is missing, motions beyond the limits) are not kept.
    keep = {os.path.realpath(p) for p in character.asset_paths()}
    if character.model_pmx is None and os.path.isdir(model_dir):
        shutil.rmtree(model_dir, ignore_errors=True)
        created.remove(model_dir) if model_dir in created else None
    for p in motion_files.values():
        if os.path.realpath(p) not in keep:
            _unlink(p)
    return character


def _build_character(m, model_files, motion_files):
    name = ch.sanitize_line(m["name"], ch.NAME_MAX).strip() or "キャラクター"
    emotions = {}
    for tag, e in m["emotions"].items():
        emotion = emo.from_tag(tag)
        if emotion is None:
            continue
        rows = {}
        for r in e["morphs"]:
            n = ch.sanitize_line(r["name"], ch.MORPH_NAME_MAX).strip()
            if n and len(rows) < ch.MAX_MORPH_ROWS:
                rows[n] = min(max(float(r["weight"]), 0.0), 1.0) if r["weight"] == r["weight"] else 0.0
        action = motion_files.get(e["actionVmd"]) if e.get("actionVmd") else None
        if rows or action:
            emotions[emotion] = emo.EmotionAction(tuple(emo.MorphSpec(n, w) for n, w in rows.items()), action)
    pmx = m.get("modelPmx")
    return ch.Character(
        0, name, model_files.get(pmx) if isinstance(pmx, str) and pmx.lower().endswith(".pmx") else None,
        ch.sanitize_persona(m["persona"]),
        tuple(list(dict.fromkeys(motion_files[v] for v in m["idleVmds"] if v in motion_files))[:ch.MAX_IDLE_MOTIONS]),
        emotions, ch.clamp(m["x"], ch.X_RANGE), ch.clamp(m["y"], ch.Y_RANGE), ch.clamp(m["scale"], ch.SCALE_RANGE) or 1.0,
        ch.clamp(m["rotYDeg"], ch.ROT_RANGE))
