"""ctypes binding of libmmdchat (Saba + Bullet MMD renderer, see native/CApi.cpp)."""

import ctypes
import os

_lib = None


def _candidates():
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(os.path.dirname(here))
    return [os.environ.get("CHARACTERCHAT_NATIVE_LIB"), "/app/lib/libmmdchat.so",
            os.path.join(root, "build", "native", "libmmdchat.so"), "libmmdchat.so"]


def load():
    """The native library, or None when it cannot be loaded (the chat then works without an avatar)."""
    global _lib
    if _lib is not None:
        return _lib
    for path in _candidates():
        if not path:
            continue
        try:
            lib = ctypes.CDLL(path)
        except OSError:
            continue
        vp, c_int, c_float, c_char_p = ctypes.c_void_p, ctypes.c_int, ctypes.c_float, ctypes.c_char_p
        sig = {
            "mmd_create": ([], vp), "mmd_init_gl": ([vp], c_int), "mmd_resize": ([vp, c_int, c_int], None),
            "mmd_prepare": ([c_char_p, ctypes.POINTER(c_char_p), c_int, ctypes.POINTER(c_int), ctypes.POINTER(c_int)], vp),
            "mmd_free_prepared": ([vp], None), "mmd_adopt": ([vp, vp], c_int), "mmd_unload": ([vp], None),
            "mmd_set_morph": ([vp, c_char_p, c_float, c_float], None), "mmd_clear_morphs": ([vp, c_float], None),
            "mmd_play_action": ([vp, c_char_p, c_float], c_int),
            "mmd_set_transform": ([vp, c_float, c_float, c_float, c_float], None),
            "mmd_set_sphere_enabled": ([vp, c_int], None), "mmd_render": ([vp, ctypes.c_double], c_int),
            "mmd_reset_clock": ([vp], None), "mmd_destroy": ([vp], None),
        }
        for name, (args, res) in sig.items():
            fn = getattr(lib, name)
            fn.argtypes = args
            fn.restype = res
        _lib = lib
        return lib
    return None


def prepare(pmx, vmds):
    """GL-free part of a load (thread-safe; ctypes drops the GIL). Returns (handle|None, model_rc, motion_rc)."""
    lib = load()
    if lib is None:
        return None, -2, -2
    arr = (ctypes.c_char_p * max(1, len(vmds)))(*[v.encode() for v in vmds])
    mrc, vrc = ctypes.c_int(0), ctypes.c_int(0)
    h = lib.mmd_prepare(pmx.encode(), arr, len(vmds), ctypes.byref(mrc), ctypes.byref(vrc))
    return h, mrc.value, vrc.value


def free_prepared(h):
    lib = load()
    if lib is not None and h:
        lib.mmd_free_prepared(h)


MODEL_MESSAGES = {-1: "パスが空です", -2: "描画の初期化前です", -3: "PMXファイルを解析できません", -4: "頂点がありません",
                  -5: "未対応のインデックス形式です"}
