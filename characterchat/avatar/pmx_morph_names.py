"""Fail-soft reader of the morph names of a PMX 2.0 / 2.1 file (for the emotion editor's suggestions).
Anything unexpected (other version, truncation, absurd counts, > 200 MB, > 5 s) yields an empty list."""

import os
import struct
import time
from collections import OrderedDict

MAX_FILE_BYTES = 200 * 1024 * 1024
TIME_LIMIT = 5.0
MAX_COUNT = 2_000_000
MAX_FACE_INDICES = 12_000_000
MAX_MORPHS = 50_000
MAX_NAME_CHARS = 100
MAX_TEXT_BYTES = 1 << 20


class _Bail(Exception):
    def __init__(self, timeout=False):
        super().__init__()
        self.timeout = timeout


class _Cursor:
    def __init__(self, f, length, deadline):
        self.f = f
        self.length = length
        self.pos = 0
        self.deadline = deadline
        self.ticks = 0

    def check(self):
        if time.monotonic() > self.deadline:
            raise _Bail(True)

    def read(self, n):
        if n < 0 or n > self.length - self.pos:
            raise _Bail()
        self.f.seek(self.pos)
        b = self.f.read(n)
        if len(b) != n:
            raise _Bail()
        self.pos += n
        self.ticks += 1
        if self.ticks & 0x3FF == 0:
            self.check()
        return b

    def u8(self):
        return self.read(1)[0]

    def i16(self):
        return struct.unpack("<H", self.read(2))[0]

    def i32(self):
        return struct.unpack("<i", self.read(4))[0]

    def skip(self, n):
        if n < 0 or n > self.length - self.pos:
            raise _Bail()
        self.pos += n


def _parse(c):
    if c.read(4) != b"PMX ":
        raise _Bail()
    v = struct.unpack("<f", c.read(4))[0]
    if abs(v - 2.0) < 1e-3:
        v21 = False
    elif abs(v - 2.1) < 1e-3:
        v21 = True
    else:
        raise _Bail()
    g = c.u8()
    if g < 8:
        raise _Bail()
    enc = c.u8()
    if enc not in (0, 1):
        raise _Bail()
    utf8 = enc == 1
    add_uv = c.u8()
    if add_uv > 4:
        raise _Bail()

    def idx():
        s = c.u8()
        if s not in (1, 2, 4):
            raise _Bail()
        return s

    vi, ti, mi, bi, mo, ri = idx(), idx(), idx(), idx(), idx(), idx()
    c.skip(g - 8)

    def skip_text():
        n = c.i32()
        if n < 0:
            raise _Bail()
        c.skip(n)

    def read_text():
        n = c.i32()
        if n < 0 or n > MAX_TEXT_BYTES:
            raise _Bail()
        b = c.read(n)
        if not utf8 and n % 2:
            raise _Bail()
        return b.decode("utf-8" if utf8 else "utf-16-le", errors="strict")

    def count(limit):
        n = c.i32()
        if n < 0 or n > limit:
            raise _Bail()
        return n

    for _ in range(4):
        skip_text()
    n = count(MAX_COUNT)
    fixed = 12 + 12 + 8 + 16 * add_uv
    for i in range(n):
        if i & 0xFFF == 0:
            c.check()
        c.skip(fixed)
        t = c.u8()
        if t == 0:
            extra = bi
        elif t == 1:
            extra = 2 * bi + 4
        elif t == 2:
            extra = 4 * bi + 16
        elif t == 4 and v21:
            extra = 4 * bi + 16
        elif t == 3:
            extra = 2 * bi + 4 + 36
        else:
            raise _Bail()
        c.skip(extra + 4)
    c.skip(count(MAX_FACE_INDICES) * vi)
    for i in range(count(MAX_COUNT)):
        skip_text()
    for i in range(count(MAX_COUNT)):
        if i & 0xFFF == 0:
            c.check()
        skip_text()
        skip_text()
        c.skip(16 + 12 + 4 + 12 + 1 + 16 + 4 + 2 * ti + 1)
        tf = c.u8()
        if tf == 0:
            c.skip(ti)
        elif tf == 1:
            c.skip(1)
        else:
            raise _Bail()
        skip_text()
        c.skip(4)
    for i in range(count(MAX_COUNT)):
        if i & 0xFFF == 0:
            c.check()
        skip_text()
        skip_text()
        c.skip(12 + bi + 4)
        flags = c.i16()
        c.skip(bi if flags & 0x0001 else 12)
        if flags & 0x0300:
            c.skip(bi + 4)
        if flags & 0x0400:
            c.skip(12)
        if flags & 0x0800:
            c.skip(24)
        if flags & 0x2000:
            c.skip(4)
        if flags & 0x0020:
            c.skip(bi + 8)
            for _ in range(count(MAX_COUNT)):
                c.skip(bi)
                lim = c.u8()
                if lim == 1:
                    c.skip(24)
                elif lim != 0:
                    raise _Bail()
    names = []
    for i in range(count(MAX_MORPHS)):
        if i & 0xFF == 0:
            c.check()
        name = read_text()
        skip_text()
        c.skip(1)
        t = c.u8()
        offsets = count(MAX_COUNT)
        sizes = {0: mo + 4, 1: vi + 12, 2: bi + 28, 3: vi + 16, 4: vi + 16, 5: vi + 16, 6: vi + 16, 7: vi + 16, 8: mi + 1 + 112}
        if t in sizes:
            size = sizes[t]
        elif t == 9 and v21:
            size = mo + 4
        elif t == 10 and v21:
            size = ri + 1 + 24
        else:
            raise _Bail()
        c.skip(size * offsets)
        clean = name.strip()
        if clean and len(clean) <= MAX_NAME_CHARS and not any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in clean) \
                and clean not in names:
            names.append(clean)
    return names


def _read(path, time_limit):
    """(names, definitive)."""
    try:
        size = os.path.getsize(path)
        if not os.path.isfile(path) or not (1 <= size <= MAX_FILE_BYTES):
            return [], True
        with open(path, "rb") as f:
            return _parse(_Cursor(f, size, time.monotonic() + time_limit)), True
    except _Bail as b:
        return [], not b.timeout
    except Exception:
        return [], False


_cache = OrderedDict()


def read_cached(path, time_limit=TIME_LIMIT):
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    if key in _cache:
        return _cache[key]
    names, definitive = _read(path, time_limit)
    if definitive:
        _cache[key] = names
        while len(_cache) > 8:
            _cache.popitem(last=False)
    return names
