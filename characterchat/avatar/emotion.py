"""The fixed emotion set the LLM chooses from, and the persisted emotion-map codec."""

import json
from dataclasses import dataclass

EMOTIONS = ("neutral", "joy", "sad", "angry", "surprised", "troubled", "shy")
NEUTRAL, JOY, SAD, ANGRY, SURPRISED, TROUBLED, SHY = EMOTIONS

LABELS = {"neutral": "通常", "joy": "喜び", "sad": "悲しみ", "angry": "怒り", "surprised": "驚き", "troubled": "困惑", "shy": "照れ"}


def from_tag(s):
    """Case-insensitive lookup; unknown tags yield None."""
    t = s.lower()
    return t if t in EMOTIONS else None


@dataclass(frozen=True)
class MorphSpec:
    name: str
    weight: float


@dataclass(frozen=True)
class EmotionAction:
    morphs: tuple
    action_vmd: str = None


def encode_map(m):
    return json.dumps({e: {"morphs": [{"name": s.name, "weight": s.weight} for s in a.morphs], "actionVmd": a.action_vmd}
                       for e, a in m.items()}, ensure_ascii=False)


def _decode_action(v):
    morphs = tuple(MorphSpec(str(x["name"]), float(x["weight"])) for x in v.get("morphs", []))
    vmd = v.get("actionVmd")
    if vmd is not None and not isinstance(vmd, str):
        raise ValueError("actionVmd")
    return EmotionAction(morphs, vmd)


def decode_map(s):
    """Unknown emotion keys are dropped; corrupt JSON yields an empty map."""
    try:
        raw = json.loads(s)
        return {from_tag(k): _decode_action(v) for k, v in raw.items() if from_tag(k)}
    except Exception:
        return {}


def decode_map_strict(s):
    """Raises on corrupt JSON or an unknown emotion tag."""
    raw = json.loads(s)
    if not isinstance(raw, dict):
        raise ValueError("not a map")
    out = {}
    for k, v in raw.items():
        e = from_tag(k)
        if e is None:
            raise ValueError("unknown emotion")
        out[e] = _decode_action(v)
    return out


def encode_list(lst):
    return json.dumps(list(lst), ensure_ascii=False)


def decode_list(s):
    try:
        v = json.loads(s)
        return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []
    except Exception:
        return []


def decode_list_strict(s):
    v = json.loads(s)
    if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
        raise ValueError("not a string list")
    return v
