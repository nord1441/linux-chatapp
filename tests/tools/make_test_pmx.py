"""Writes a minimal PMX 2.0 model (a coloured box, one bone, one vertex morph "笑い") for manual / smoke tests.

Usage: python3 tests/tools/make_test_pmx.py OUT_DIR
"""

import os
import struct
import sys


def text(s):
    b = s.encode("utf-16-le")
    return struct.pack("<i", len(b)) + b


def build():
    out = bytearray(b"PMX " + struct.pack("<f", 2.0))
    out += bytes([8, 0, 0, 4, 1, 1, 1, 1, 1])
    out += text("テスト箱") + text("TestBox") + text("") + text("")
    w, h, d = 3.0, 18.0, 2.0
    corners = [(-w, 0, -d), (w, 0, -d), (w, h, -d), (-w, h, -d), (-w, 0, d), (w, 0, d), (w, h, d), (-w, h, d)]
    faces = [(0, 1, 2, 3, (0, 0, -1)), (5, 4, 7, 6, (0, 0, 1)), (4, 0, 3, 7, (-1, 0, 0)), (1, 5, 6, 2, (1, 0, 0)),
             (3, 2, 6, 7, (0, 1, 0)), (4, 5, 1, 0, (0, -1, 0))]
    verts, idx = [], []
    for a, b, c, e, n in faces:
        base = len(verts)
        for k in (a, b, c, e):
            verts.append((corners[k], n))
        idx += [base, base + 2, base + 1, base, base + 3, base + 2]
    out += struct.pack("<i", len(verts))
    for (x, y, z), (nx, ny, nz) in verts:
        out += struct.pack("<8f", x, y, z, nx, ny, nz, 0.0, 0.0) + bytes([0, 0]) + struct.pack("<f", 1.0)
    out += struct.pack("<i", len(idx)) + b"".join(struct.pack("<i", i) for i in idx)
    out += struct.pack("<i", 0)  # textures
    out += struct.pack("<i", 1)
    out += text("材質") + text("mat") + struct.pack("<4f", 0.95, 0.55, 0.7, 1.0) + struct.pack("<3f", 0.1, 0.1, 0.1)
    out += struct.pack("<f", 5.0) + struct.pack("<3f", 0.4, 0.3, 0.35) + bytes([0x01 | 0x10])
    out += struct.pack("<4f", 0, 0, 0, 1) + struct.pack("<f", 1.0) + bytes([0xFF, 0xFF, 0, 0, 0xFF]) + text("")
    out += struct.pack("<i", len(idx))
    out += struct.pack("<i", 1)
    out += text("センター") + text("center") + struct.pack("<3f", 0, 0, 0) + bytes([0xFF]) + struct.pack("<i", 0)
    out += struct.pack("<H", 0x0002 | 0x0004 | 0x0008 | 0x0010) + struct.pack("<3f", 0, 1, 0)
    out += struct.pack("<i", 1)
    top = [i for i, ((x, y, z), _) in enumerate(verts) if y > 0]
    out += text("笑い") + text("smile") + bytes([3, 1]) + struct.pack("<i", len(top))
    for i in top:
        out += struct.pack("<i", i) + struct.pack("<3f", 2.0, 0, 0)
    out += struct.pack("<i", 0) + struct.pack("<i", 0) + struct.pack("<i", 0)  # frames, rigid bodies, joints
    return bytes(out)


if __name__ == "__main__":
    d = sys.argv[1]
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "box.pmx"), "wb") as f:
        f.write(build())
    print(os.path.join(d, "box.pmx"))
